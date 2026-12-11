import { CrawlioConfig } from './CrawlioConfig';

export interface ConfigRuleGroup {
    check(config: CrawlioConfig): readonly string[];
}
