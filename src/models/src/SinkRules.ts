import { BlankText } from './BlankText';
import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig, Sink } from './CrawlioConfig';
import { messageAt, quoted } from './ValidationMessage';

export class SinkRules implements ConfigRuleGroup {
    private readonly blankText = new BlankText();

    check(config: CrawlioConfig): readonly string[] {
        return (config.sinks ?? []).flatMap((sink, index) => this.blankBusName(sink, index));
    }

    private blankBusName(sink: Sink, sinkIndex: number): string[] {
        if (sink.type !== 'eventbridge' || !this.blankText.isBlank(sink.busName)) {
            return [];
        }

        return [messageAt(`/sinks/${sinkIndex}/busName`, `bus name ${quoted(sink.busName)} must not be blank`)];
    }
}
