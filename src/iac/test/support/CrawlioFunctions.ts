export const INGEST_HANDLER = 'crawlio.handlers.ingest.handler';
export const LIST_TABLES_HANDLER = 'crawlio.handlers.reconcile.list_tables';
export const PLAN_TABLE_HANDLER = 'crawlio.handlers.reconcile.plan_table';
export const APPLY_PARTITION_HANDLER = 'crawlio.handlers.reconcile.apply_partition';
export const SUMMARIZE_RUN_HANDLER = 'crawlio.handlers.reconcile.summarize_run';

export type CrawlioFunctionName = 'ingest' | 'list_tables' | 'plan_table' | 'apply_partition';

export interface CrawlioFunctionSpec {
    readonly name: CrawlioFunctionName;
    readonly handler: string;
}

export const CRAWLIO_FUNCTIONS: readonly CrawlioFunctionSpec[] = [
    { name: 'ingest', handler: INGEST_HANDLER },
    { name: 'list_tables', handler: LIST_TABLES_HANDLER },
    { name: 'plan_table', handler: PLAN_TABLE_HANDLER },
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER }
];
