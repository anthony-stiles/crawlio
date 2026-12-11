import { ColumnRules } from './ColumnRules';
import { ColumnTypeRules } from './ColumnTypeRules';
import { CompatibilityRules } from './CompatibilityRules';
import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig } from './CrawlioConfig';
import { CsvFormatRules } from './CsvFormatRules';
import { PartitionKeyRules } from './PartitionKeyRules';
import { SinkRules } from './SinkRules';
import { TableRules } from './TableRules';
import { TimeZoneRule } from './TimeZoneRule';

export class ConfigSemanticRules {
    private readonly ruleGroups: readonly ConfigRuleGroup[] = [
        new TableRules(),
        new ColumnRules(),
        new ColumnTypeRules(),
        new PartitionKeyRules(),
        new CsvFormatRules(),
        new SinkRules(),
        new TimeZoneRule(),
        new CompatibilityRules()
    ];

    check(config: CrawlioConfig): readonly string[] {
        return this.ruleGroups.flatMap((group) => group.check(config));
    }
}
