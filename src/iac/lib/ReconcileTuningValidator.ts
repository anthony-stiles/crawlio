import { CrawlioProps } from './CrawlioProps';

const MINIMUM_ITEM_CONCURRENCY = 1;
const MAXIMUM_ITEM_CONCURRENCY = 10000;
const MINIMUM_TABLE_CONCURRENCY = 1;
const MAXIMUM_TABLE_CONCURRENCY = 40;
const MINIMUM_TOLERATED_FAILURE_PERCENTAGE = 0;
const MAXIMUM_TOLERATED_FAILURE_PERCENTAGE = 100;

export class ReconcileTuningValidator {
    constructor(private readonly props: CrawlioProps) {}

    validate(): void {
        const { reconcileItemConcurrency, reconcileTableConcurrency, reconcileToleratedFailurePercentage } = this.props;

        this.requireIntegerInRange(
            'reconcileItemConcurrency',
            reconcileItemConcurrency,
            MINIMUM_ITEM_CONCURRENCY,
            MAXIMUM_ITEM_CONCURRENCY
        );
        this.requireIntegerInRange(
            'reconcileTableConcurrency',
            reconcileTableConcurrency,
            MINIMUM_TABLE_CONCURRENCY,
            MAXIMUM_TABLE_CONCURRENCY
        );
        this.requirePercentage('reconcileToleratedFailurePercentage', reconcileToleratedFailurePercentage);
    }

    private requireIntegerInRange(name: string, value: number | undefined, minimum: number, maximum: number): void {
        if (value === undefined) {
            return;
        }

        if (!Number.isInteger(value) || value < minimum || value > maximum) {
            throw new Error(`${name} must be an integer from ${minimum} to ${maximum} but was ${value}`);
        }
    }

    private requirePercentage(name: string, value: number | undefined): void {
        if (value === undefined) {
            return;
        }

        const isPercentage =
            Number.isFinite(value) && value >= MINIMUM_TOLERATED_FAILURE_PERCENTAGE && value <= MAXIMUM_TOLERATED_FAILURE_PERCENTAGE;
        if (!isPercentage) {
            const supportedRange = `${MINIMUM_TOLERATED_FAILURE_PERCENTAGE} to ${MAXIMUM_TOLERATED_FAILURE_PERCENTAGE}`;

            throw new Error(`${name} must be a number from ${supportedRange} but was ${value}`);
        }
    }
}
