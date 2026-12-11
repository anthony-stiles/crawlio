import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig, ScopedSettings } from './CrawlioConfig';
import { TimeZoneName } from './TimeZoneName';
import { messageAt, quoted } from './ValidationMessage';

export class TimeZoneRule implements ConfigRuleGroup {
    private readonly timeZoneName = new TimeZoneName();

    check(config: CrawlioConfig): readonly string[] {
        return [
            ...this.unknownTimeZoneIn('/defaults', config.defaults),
            ...config.tables.flatMap((table, index) => this.unknownTimeZoneIn(`/tables/${index}`, table))
        ];
    }

    private unknownTimeZoneIn(scopePointer: string, settings: ScopedSettings): string[] {
        const { timezone } = settings;
        if (timezone === undefined || this.timeZoneName.isValid(timezone)) {
            return [];
        }

        return [messageAt(`${scopePointer}/timezone`, `unknown IANA time zone ${quoted(timezone)}`)];
    }
}
