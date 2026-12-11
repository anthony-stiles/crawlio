export type TableMode = 'active' | 'shadow';

export type Compression = 'none' | 'gzip';

export type EvolutionPreset = 'auto' | 'additive' | 'manual' | 'strict';

export type CompatibilityReader = 'unknown' | 'athena-v3' | 'spark-3.5' | 'spark-4' | 'hive-3';

export type ObjectIntegrity = 'etag' | 'sha256';

export type ApplicableChangeKind = 'columnAdded' | 'fieldAdded' | 'typeWidened';

export type NonApplicableChangeKind =
    | 'typeNarrowerInFile'
    | 'typeConflict'
    | 'positionMismatch'
    | 'columnMissing'
    | 'fieldMissing'
    | 'fieldCaseMismatch';

export type ChangeKind = ApplicableChangeKind | NonApplicableChangeKind;

export type NonApplyChangeAction = 'propose' | 'quarantine' | 'ignore';

export type ChangeAction = 'apply' | NonApplyChangeAction;

export type EventOrigin = 'notification' | 'reconcile' | 'operator';

export type DomainEventType =
    | 'PartitionAvailable'
    | 'SchemaChanged'
    | 'SchemaChangeProposed'
    | 'SchemaQuarantined'
    | 'ObjectRejected'
    | 'PartitionEmptyCandidate'
    | 'PartitionRemoved'
    | 'LayoutViolation';

export interface ColumnDefinition {
    readonly name: string;
    readonly type: string;
}

export interface PartitionKey {
    readonly name: string;
    readonly segment: string;
    readonly pattern?: string;
}

export interface PartitionIndex {
    readonly name: string;
}

export type EvolutionOverrides =
    & { readonly [kind in ApplicableChangeKind]?: ChangeAction }
    & { readonly [kind in NonApplicableChangeKind]?: NonApplyChangeAction };

export interface EvolutionPolicy {
    readonly preset?: EvolutionPreset;
    readonly overrides?: EvolutionOverrides;
    readonly bootstrap?: boolean;
}

export interface Compatibility {
    readonly readers?: readonly CompatibilityReader[];
}

export interface InspectionLimits {
    readonly parquetTailBytes?: number;
    readonly textHeadBytes?: number;
    readonly exactCountMaxBytes?: number;
}

export interface ReconcileSettings {
    readonly lookbackHours?: number;
}

export interface ParquetFormat {
    readonly type: 'parquet';
}

export interface CsvFormat {
    readonly type: 'csv';
    readonly delimiter?: string;
    readonly headerLines?: number;
    readonly quoteChar?: string | null;
    readonly compression?: Compression;
}

export interface JsonFormat {
    readonly type: 'json';
    readonly compression?: Compression;
}

export type TableFormat = ParquetFormat | CsvFormat | JsonFormat;

export interface SinkFilter {
    readonly events?: readonly DomainEventType[];
    readonly origins?: readonly EventOrigin[];
    readonly modes?: readonly TableMode[];
}

export interface LogSink {
    readonly type: 'log';
    readonly filter?: SinkFilter;
}

export interface EventBridgeSink {
    readonly type: 'eventbridge';
    readonly busName: string;
    readonly filter?: SinkFilter;
}

export type Sink = LogSink | EventBridgeSink;

export interface ScopedSettings {
    readonly mode?: TableMode;
    readonly timezone?: string;
    readonly partitionKeys?: readonly PartitionKey[];
    readonly partitionIndex?: PartitionIndex;
    readonly evolution?: EvolutionPolicy;
    readonly compatibility?: Compatibility;
    readonly inspection?: InspectionLimits;
    readonly removalGraceSeconds?: number;
    readonly reconcile?: ReconcileSettings;
    readonly integrity?: ObjectIntegrity;
}

export interface CrawlioDefaults extends ScopedSettings {
    readonly database: string;
}

export interface TableConfig extends ScopedSettings {
    readonly name: string;
    readonly location: string;
    readonly format: TableFormat;
    readonly database?: string;
    readonly columns?: readonly ColumnDefinition[];
    readonly exclude?: readonly string[];
}

export interface CrawlioConfig {
    readonly version: 1;
    readonly deployment: string;
    readonly defaults: CrawlioDefaults;
    readonly tables: readonly TableConfig[];
    readonly sinks?: readonly Sink[];
}
