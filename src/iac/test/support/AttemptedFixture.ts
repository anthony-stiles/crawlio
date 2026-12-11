import { CrawlioFixture } from './CrawlioFixture';
import { CRAWLIO_FUNCTIONS } from './CrawlioFunctions';
import { PolicyStatement } from './PolicyStatements';
import { sortedUnique } from './TemplateJson';

const LISTING_CONDITION_KEY = 's3:prefix';

export class AttemptedFixture {
    private constructor(private readonly fixture?: CrawlioFixture) {}

    static of(create: () => CrawlioFixture): AttemptedFixture {
        try {
            return new AttemptedFixture(create());
        } catch {
            return new AttemptedFixture();
        }
    }

    get rejected(): boolean {
        return this.fixture === undefined;
    }

    get grantedResources(): string[] {
        return sortedUnique(this.allowedStatements.flatMap((statement) => statement.resources));
    }

    get grantedListingPatterns(): string[] {
        return sortedUnique(this.allowedStatements.flatMap((statement) => statement.conditionValuesUnderAnyOperator(LISTING_CONDITION_KEY)));
    }

    get everyGrantedString(): string[] {
        return [...this.grantedResources, ...this.grantedListingPatterns];
    }

    private get allowedStatements(): PolicyStatement[] {
        const { fixture } = this;
        if (fixture === undefined) {
            return [];
        }

        return CRAWLIO_FUNCTIONS.flatMap(({ handler }) => fixture.resources.permissionsOfFunction(handler).allowed.all);
    }
}
