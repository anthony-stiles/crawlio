import { CrawlioConfig, CrawlioDefaults, ObjectIntegrity, TableConfig } from '../src';
import { expectExactType } from './support/TypeAssertions';
import { expectAccepted } from './support/ValidationExpectations';

const CONFIG_WITH_INTEGRITY: CrawlioConfig = {
    version: 1,
    deployment: 'example-prod',
    defaults: { database: 'example_lake', integrity: 'etag' },
    tables: [
        {
            name: 'inventory',
            location: 's3://example-lake/lake/inventory/',
            format: { type: 'parquet' },
            integrity: 'sha256'
        },
        {
            name: 'customers',
            location: 's3://example-lake/lake/customers/',
            format: { type: 'json' }
        }
    ]
};

describe('the ObjectIntegrity type', () => {
    it('offers exactly etag and sha256', () => {
        expectExactType<ObjectIntegrity, 'etag' | 'sha256'>(true);
    });

    it('lets the defaults and every table set an optional integrity', () => {
        expectExactType<CrawlioDefaults['integrity'], ObjectIntegrity | undefined>(true);
        expectExactType<TableConfig['integrity'], ObjectIntegrity | undefined>(true);
    });

    it('types a config with an integrity in the defaults and in a table as valid', () => {
        expectAccepted(CONFIG_WITH_INTEGRITY);
    });
});
