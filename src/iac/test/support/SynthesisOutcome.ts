import { Annotations, Match } from 'aws-cdk-lib/assertions';
import { CrawlioFixture } from './CrawlioFixture';
import { PolicyLimits } from './PolicyLimits';

const NAMES_A_POLICY_LIMIT = /10,?240|6,?144|managedPolicyQuota|inline polic/i;

export class SynthesisOutcome {
    private constructor(
        readonly errors: readonly string[],
        readonly violations: readonly string[]
    ) {}

    static after(fixture: CrawlioFixture, change: () => void): SynthesisOutcome {
        try {
            change();
            const annotated = Annotations.fromStack(fixture.stack)
                .findError('*', Match.anyValue())
                .map(({ entry }) => String(entry.data));

            return new SynthesisOutcome(annotated, new PolicyLimits(fixture.resources).violations);
        } catch (error) {
            return new SynthesisOutcome([error instanceof Error ? error.message : String(error)], []);
        }
    }

    get failed(): boolean {
        return this.errors.length > 0;
    }

    reasonsToReject(functionName: RegExp): string[] {
        if (!this.failed) {
            return [...this.violations];
        }

        return this.errors
            .filter((message) => !functionName.test(message) || !NAMES_A_POLICY_LIMIT.test(message))
            .map((message) => `an error that names no ${functionName.source} role and no policy limit: ${message}`);
    }
}
