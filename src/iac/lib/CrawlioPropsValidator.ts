import { Construct } from 'constructs';
import { ArchiveEncryptionValidator } from './ArchiveEncryptionValidator';
import { CrawlioProps } from './CrawlioProps';
import { GlueCatalogValidator } from './GlueCatalogValidator';
import { PolicyLiteralListValidator } from './PolicyLiteralListValidator';
import { PolicyLiteralValidator } from './PolicyLiteralValidator';
import { ReconcileTuningValidator } from './ReconcileTuningValidator';
import { SynthTimeResources } from './SynthTimeResources';

const MINIMUM_INGEST_CONCURRENCY = 2;
const MAXIMUM_INGEST_CONCURRENCY = 1000;

export class CrawlioPropsValidator {
    constructor(
        private readonly scope: Construct,
        private readonly props: CrawlioProps
    ) {}

    validate(): void {
        this.requireDatabases();
        this.requireDataLocations();
        this.requirePrefixesInEveryDataLocation();
        this.requireNoEmptyDataPrefix();
        this.requireSynthTimeResources();
        this.requireS3ManagedArchiveEncryption();
        this.requirePolicyLiterals();
        this.requireSupportedMaximumConcurrency();
        new ReconcileTuningValidator(this.props).validate();
    }

    private requireDatabases(): void {
        if (this.props.catalog.databases.length === 0) {
            throw new Error('catalog.databases must list at least one Glue database');
        }
    }

    private requireDataLocations(): void {
        if (this.props.dataLocations.length === 0) {
            throw new Error('dataLocations must list at least one bucket with its prefixes');
        }
    }

    private requirePrefixesInEveryDataLocation(): void {
        const locationIndexWithoutPrefixes = this.props.dataLocations.findIndex(({ prefixes }) => prefixes.length === 0);
        if (locationIndexWithoutPrefixes !== -1) {
            throw new Error(`dataLocations[${locationIndexWithoutPrefixes}].prefixes must list at least one prefix`);
        }
    }

    private requireNoEmptyDataPrefix(): void {
        this.props.dataLocations.forEach(({ prefixes }, locationIndex) =>
            prefixes.forEach((prefix, index) => {
                if (prefix === '') {
                    throw new Error(
                        `dataLocations[${locationIndex}].prefixes[${index}] is empty, but a data prefix must not be empty: ` +
                            'it would grant the whole bucket, so list a key prefix such as "lake/" instead'
                    );
                }
            })
        );
    }

    private requireSynthTimeResources(): void {
        const { config, dataLocations } = this.props;
        const dataEncryptionKeys = this.props.dataEncryptionKeys ?? [];
        const eventBuses = this.props.eventBuses ?? [];
        const resources = new SynthTimeResources(this.scope);

        resources.requireBucket('config.bucket', config.bucket);
        dataLocations.forEach(({ bucket }, index) => resources.requireBucket(`dataLocations[${index}].bucket`, bucket));
        dataEncryptionKeys.forEach((key, index) => resources.requireKey(`dataEncryptionKeys[${index}]`, key));
        eventBuses.forEach((eventBus, index) => resources.requireEventBus(`eventBuses[${index}]`, eventBus));
    }

    private requireS3ManagedArchiveEncryption(): void {
        new ArchiveEncryptionValidator('state.archiveBucket', this.props.state.archiveBucket).validate();
    }

    private requirePolicyLiterals(): void {
        const { config, catalog, dataLocations } = this.props;

        new PolicyLiteralValidator('config.key', config.key).validate();
        new GlueCatalogValidator(catalog.databases).validate();
        dataLocations.forEach(({ prefixes }, locationIndex) => this.requirePrefixLiterals(`dataLocations[${locationIndex}].prefixes`, prefixes));
    }

    private requirePrefixLiterals(path: string, prefixes: readonly string[]): void {
        new PolicyLiteralListValidator(path, prefixes).requireKnownAtSynthTime();
        prefixes.forEach((prefix, index) => new PolicyLiteralValidator(`${path}[${index}]`, prefix).validate());
    }

    private requireSupportedMaximumConcurrency(): void {
        const { maximumConcurrency } = this.props;
        if (maximumConcurrency === undefined) {
            return;
        }

        const isSupported =
            Number.isInteger(maximumConcurrency) &&
            maximumConcurrency >= MINIMUM_INGEST_CONCURRENCY &&
            maximumConcurrency <= MAXIMUM_INGEST_CONCURRENCY;
        if (!isSupported) {
            const supportedRange = `${MINIMUM_INGEST_CONCURRENCY} to ${MAXIMUM_INGEST_CONCURRENCY}`;

            throw new Error(`maximumConcurrency must be an integer from ${supportedRange} but was ${maximumConcurrency}`);
        }
    }
}
