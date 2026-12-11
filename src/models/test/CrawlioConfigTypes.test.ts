import {
    ColumnDefinition,
    Compatibility,
    CompatibilityReader,
    ConfigValidationResult,
    ConfigValidator,
    CrawlioConfig,
    CrawlioDefaults,
    EventOrigin,
    EvolutionPolicy,
    EvolutionPreset,
    InspectionLimits,
    PartitionIndex,
    PartitionKey,
    ReconcileSettings,
    Sink,
    SinkFilter,
    TableConfig,
    TableFormat
} from '../src';
import { documentWith } from './support/ConfigDocument';
import { ALL_EVENT_ORIGINS, ALL_EVENT_TYPES, ALL_TABLE_MODES, NAMED_COMPATIBILITY_READERS } from './support/ConfigVocabulary';
import { expectExactType } from './support/TypeAssertions';
import { expectAccepted } from './support/ValidationExpectations';

const PARTITION_KEYS: PartitionKey[] = [
    { name: 'arrivalyear', segment: 'arrivalYear={value}', pattern: '\\d{4}' },
    { name: 'arrivalmonth', segment: 'arrivalMonth={value}' }
];

const PARTITION_INDEX: PartitionIndex = { name: 'example_partition_index' };

const EVOLUTION: EvolutionPolicy = {
    preset: 'additive',
    overrides: {
        typeWidened: 'apply',
        typeConflict: 'ignore'
    },
    bootstrap: true
};

const AUTO_EVOLUTION: EvolutionPolicy = { preset: 'auto' };

const STRICT_EVOLUTION: EvolutionPolicy = { preset: 'strict' };

const MANUAL_EVOLUTION: EvolutionPolicy = { preset: 'manual' };

const DEFAULT_COMPATIBILITY: Compatibility = { readers: NAMED_COMPATIBILITY_READERS };

const TABLE_COMPATIBILITY: Compatibility = { readers: ['unknown']};

const SPARK_COMPATIBILITY: Compatibility = { readers: ['spark-3.5', 'spark-4']};

const EMPTY_COMPATIBILITY: Compatibility = {};

const INSPECTION: InspectionLimits = {
    parquetTailBytes: 131072,
    textHeadBytes: 4096,
    exactCountMaxBytes: 1
};

const COLUMNS: ColumnDefinition[] = [
    { name: 'item_id', type: 'bigint' },
    { name: 'comp_cd', type: 'string' }
];

const GZIPPED_JSON: TableFormat = { type: 'json', compression: 'gzip' };

const DEFAULT_RECONCILE: ReconcileSettings = { lookbackHours: 72 };

const TABLE_RECONCILE: ReconcileSettings = { lookbackHours: 24 };

const LOG_FILTER: SinkFilter = {
    modes: ['shadow']
};

const EVENTBRIDGE_FILTER: SinkFilter = {
    events: ALL_EVENT_TYPES,
    origins: ALL_EVENT_ORIGINS,
    modes: ALL_TABLE_MODES
};

const SHADOW_PARQUET_TABLE: TableConfig = {
    name: 'inventory',
    location: 's3://example-lake/lake/inventory/',
    format: { type: 'parquet' },
    database: 'example_lake_shadow',
    mode: 'shadow',
    timezone: 'America/Chicago',
    partitionKeys: PARTITION_KEYS,
    partitionIndex: PARTITION_INDEX,
    evolution: EVOLUTION,
    compatibility: TABLE_COMPATIBILITY,
    inspection: INSPECTION,
    removalGraceSeconds: 0,
    reconcile: TABLE_RECONCILE,
    columns: COLUMNS,
    exclude: ['**/_temporary/**']
};

const LOG_SINK: Sink = { type: 'log', filter: LOG_FILTER };

const EVENTBRIDGE_SINK: Sink = {
    type: 'eventbridge',
    busName: 'crawlio-events',
    filter: EVENTBRIDGE_FILTER
};

const FULL_CONFIG: CrawlioConfig = {
    version: 1,
    deployment: 'example-prod',
    defaults: {
        database: 'example_lake',
        mode: 'active',
        timezone: 'UTC',
        partitionKeys: PARTITION_KEYS,
        partitionIndex: PARTITION_INDEX,
        evolution: AUTO_EVOLUTION,
        compatibility: DEFAULT_COMPATIBILITY,
        inspection: INSPECTION,
        removalGraceSeconds: 1800,
        reconcile: DEFAULT_RECONCILE
    },
    tables: [
        SHADOW_PARQUET_TABLE,
        {
            name: 'rates',
            location: 's3://example-lake/lake/rates/',
            format: { type: 'csv', delimiter: '|', headerLines: 0, quoteChar: '"', compression: 'gzip' },
            columns: COLUMNS,
            evolution: STRICT_EVOLUTION,
            compatibility: SPARK_COMPATIBILITY
        },
        {
            name: 'rate_quotes',
            location: 's3://example-lake/lake/rate-quotes/',
            format: { type: 'csv', delimiter: ',', headerLines: 1, quoteChar: null, compression: 'none' },
            columns: COLUMNS,
            evolution: MANUAL_EVOLUTION,
            compatibility: EMPTY_COMPATIBILITY
        },
        {
            name: 'customers',
            location: 's3://example-lake/lake/customers/',
            format: GZIPPED_JSON
        }
    ],
    sinks: [LOG_SINK, EVENTBRIDGE_SINK]
};

const MINIMAL_CONFIG: CrawlioConfig = {
    version: 1,
    deployment: 'example-prod',
    defaults: { database: 'example_lake' },
    tables: [
        {
            name: 'inventory',
            location: 's3://example-lake/lake/inventory/',
            format: { type: 'parquet' }
        }
    ]
};

describe('a typed CrawlioConfig', () => {
    it('with every optional property validates', () => {
        expectAccepted(FULL_CONFIG);
    });

    it('with only required properties validates', () => {
        expectAccepted(MINIMAL_CONFIG);
    });
});

describe('ConfigValidationResult', () => {
    it('offers the config of a valid document', () => {
        const result: ConfigValidationResult = new ConfigValidator().validate(FULL_CONFIG);

        const deployment = result.valid ? result.config.deployment : undefined;

        expect(deployment).toBe('example-prod');
    });

    it('offers the errors of an invalid document', () => {
        const result: ConfigValidationResult = new ConfigValidator().validate(documentWith('/version', 2));

        const errors: readonly string[] = result.valid ? [] : result.errors;

        expect(errors.length).toBeGreaterThan(0);
    });
});

describe('the exported vocabulary types', () => {
    it('offer exactly the four evolution presets', () => {
        expectExactType<EvolutionPreset, 'auto' | 'additive' | 'manual' | 'strict'>(true);
    });

    it('offer exactly the five compatibility readers', () => {
        expectExactType<CompatibilityReader, 'unknown' | 'athena-v3' | 'spark-3.5' | 'spark-4' | 'hive-3'>(true);
    });

    it('offer exactly the three event origins', () => {
        expectExactType<EventOrigin, 'notification' | 'reconcile' | 'operator'>(true);
    });
});

describe('the compatibility types', () => {
    it('list the readers of a compatibility as compatibility readers', () => {
        expectExactType<NonNullable<Compatibility['readers']>[number], CompatibilityReader>(true);
    });

    it('make the readers optional', () => {
        expectExactType<Partial<Compatibility>, Compatibility>(true);
    });

    it('let the defaults and every table set a compatibility', () => {
        expectExactType<CrawlioDefaults['compatibility'], Compatibility | undefined>(true);
        expectExactType<TableConfig['compatibility'], Compatibility | undefined>(true);
    });
});
