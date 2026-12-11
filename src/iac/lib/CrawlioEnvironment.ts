import { ArchiveLocation } from './ArchiveLocation';
import { CrawlioProps } from './CrawlioProps';
import { CrawlioSettings } from './CrawlioSettings';

export class CrawlioEnvironment {
    constructor(
        private readonly props: CrawlioProps,
        private readonly settings: CrawlioSettings,
        private readonly archive: ArchiveLocation
    ) {}

    get variables(): Record<string, string> {
        const { config, state } = this.props;

        return {
            CRAWLIO_CONFIG_URI: `s3://${config.bucket.bucketName}/${config.key}`,
            CRAWLIO_STATE_TABLE: state.stateTable.tableName,
            CRAWLIO_OBJECTS_TABLE: state.objectsTable.tableName,
            CRAWLIO_ARCHIVE_URI: this.archive.uri,
            CRAWLIO_DRY_RUN: String(this.settings.dryRun),
            CRAWLIO_LOG_LEVEL: this.settings.logLevel
        };
    }
}
