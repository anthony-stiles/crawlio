import { CrawlioFixture } from './CrawlioFixture';
import { TemplateResource } from './TemplateResource';
import { asObject, JsonObject, listOf } from './TemplateJson';

export function scheduleRuleOf(fixture: CrawlioFixture): TemplateResource {
    return fixture.resources.only('AWS::Events::Rule');
}

export function scheduleTargetOf(fixture: CrawlioFixture): JsonObject {
    const [target] = listOf(scheduleRuleOf(fixture).properties.Targets);

    return asObject(target);
}

export function scheduleDeadLetterQueueOf(fixture: CrawlioFixture): TemplateResource {
    return fixture.resources.referencedBy(asObject(scheduleTargetOf(fixture).DeadLetterConfig).Arn);
}
