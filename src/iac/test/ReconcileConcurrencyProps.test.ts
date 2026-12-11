import { createFixture, FixtureOverrides } from './support/CrawlioFixture';
import { reconcileAllFlow, reconcileTableFlow } from './support/ReconcileFlows';
import { messageThrownBy } from './support/ThrownMessage';

const DEFAULT_ITEM_CONCURRENCY = 5;
const DEFAULT_TABLE_CONCURRENCY = 2;
const DEFAULT_INGEST_CONCURRENCY = 10;
const DEFAULT_TOLERATED_FAILURE_PERCENTAGE = 0;

function itemConcurrencyOf(overrides: FixtureOverrides): number | undefined {
    return reconcileTableFlow(overrides).applyPlanItems.MaxConcurrency;
}

function tableConcurrencyOf(overrides: FixtureOverrides): number | undefined {
    return reconcileAllFlow(overrides).tableMap.MaxConcurrency;
}

function toleratedFailurePercentageOf(overrides: FixtureOverrides): number {
    return reconcileTableFlow(overrides).applyPlanItems.ToleratedFailurePercentage ?? DEFAULT_TOLERATED_FAILURE_PERCENTAGE;
}

function ingestConcurrencyOf(overrides: FixtureOverrides): unknown {
    return createFixture(overrides).resources.only('AWS::Lambda::EventSourceMapping').properties.ScalingConfig;
}

describe('Reconcile concurrency and failure tolerance props', () => {
    describe('defaults', () => {
        it('applies five plan items at once', () => {
            expect(itemConcurrencyOf({})).toBe(DEFAULT_ITEM_CONCURRENCY);
        });

        it('reconciles two tables at once', () => {
            expect(tableConcurrencyOf({})).toBe(DEFAULT_TABLE_CONCURRENCY);
        });

        it('tolerates no failed plan item', () => {
            expect(toleratedFailurePercentageOf({})).toBe(DEFAULT_TOLERATED_FAILURE_PERCENTAGE);
        });

        it('runs at most ten ingest invocations at once', () => {
            expect(ingestConcurrencyOf({})).toEqual({ MaximumConcurrency: DEFAULT_INGEST_CONCURRENCY });
        });
    });

    describe('reconcileItemConcurrency', () => {
        it.each([1, 7, 10000])('applies %i plan items at once when asked', (reconcileItemConcurrency) => {
            expect(itemConcurrencyOf({ reconcileItemConcurrency })).toBe(reconcileItemConcurrency);
        });

        it('leaves the table concurrency and the ingest concurrency alone', () => {
            const overrides = { reconcileItemConcurrency: 7 };

            expect(tableConcurrencyOf(overrides)).toBe(DEFAULT_TABLE_CONCURRENCY);
            expect(ingestConcurrencyOf(overrides)).toEqual({ MaximumConcurrency: DEFAULT_INGEST_CONCURRENCY });
        });

        it.each([0, 10001, 2.5, -1, Number.NaN, Number.POSITIVE_INFINITY])('rejects %p and names the prop and the value', (value) => {
            const message = messageThrownBy(() => createFixture({ reconcileItemConcurrency: value }));

            expect(message).toContain('reconcileItemConcurrency');
            expect(message).toContain(String(value));
        });
    });

    describe('reconcileTableConcurrency', () => {
        it.each([1, 7, 40])('reconciles %i tables at once when asked', (reconcileTableConcurrency) => {
            expect(tableConcurrencyOf({ reconcileTableConcurrency })).toBe(reconcileTableConcurrency);
        });

        it('leaves the item concurrency and the ingest concurrency alone', () => {
            const overrides = { reconcileTableConcurrency: 7 };

            expect(itemConcurrencyOf(overrides)).toBe(DEFAULT_ITEM_CONCURRENCY);
            expect(ingestConcurrencyOf(overrides)).toEqual({ MaximumConcurrency: DEFAULT_INGEST_CONCURRENCY });
        });

        it.each([0, 41, 2.5, -1, Number.NaN, Number.POSITIVE_INFINITY])('rejects %p and names the prop and the value', (value) => {
            const message = messageThrownBy(() => createFixture({ reconcileTableConcurrency: value }));

            expect(message).toContain('reconcileTableConcurrency');
            expect(message).toContain(String(value));
        });
    });

    describe('reconcileToleratedFailurePercentage', () => {
        it.each([0.5, 12.5, 100])('tolerates %p percent of failed plan items when asked', (reconcileToleratedFailurePercentage) => {
            expect(toleratedFailurePercentageOf({ reconcileToleratedFailurePercentage })).toBe(reconcileToleratedFailurePercentage);
        });

        it('accepts zero', () => {
            expect(toleratedFailurePercentageOf({ reconcileToleratedFailurePercentage: 0 })).toBe(0);
        });

        it.each([-1, -0.5, 100.5, 101, Number.NaN, Number.POSITIVE_INFINITY])('rejects %p and names the prop and the value', (value) => {
            const message = messageThrownBy(() => createFixture({ reconcileToleratedFailurePercentage: value }));

            expect(message).toContain('reconcileToleratedFailurePercentage');
            expect(message).toContain(String(value));
        });
    });

    describe('maximumConcurrency', () => {
        it('changes only the ingest concurrency', () => {
            const overrides = { maximumConcurrency: 25 };

            expect(ingestConcurrencyOf(overrides)).toEqual({ MaximumConcurrency: 25 });
            expect(itemConcurrencyOf(overrides)).toBe(DEFAULT_ITEM_CONCURRENCY);
            expect(tableConcurrencyOf(overrides)).toBe(DEFAULT_TABLE_CONCURRENCY);
        });
    });
});
