import { Duration, RemovalPolicy } from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { ArchiveEncryptionValidator } from './ArchiveEncryptionValidator';
import { CrawlioStateProps } from './CrawlioState';
import { ExistingTablesValidator } from './ExistingTablesValidator';
import { PolicyLiteralValidator } from './PolicyLiteralValidator';
import { SynthTimeResources } from './SynthTimeResources';
import { TableRecovery } from './TableRecovery';

const SUPPORTED_REMOVAL_POLICIES = [RemovalPolicy.RETAIN, RemovalPolicy.DESTROY];
const MILLISECONDS_PER_DAY = Duration.days(1).toMilliseconds();
const MAXIMUM_ARCHIVE_PREFIX_BYTES = 1024;

export class CrawlioStateValidator {
    constructor(
        private readonly scope: Construct,
        private readonly props: CrawlioStateProps
    ) {}

    validate(): void {
        this.requireSynthTimeArchiveBucket();
        this.requireSupportedRemovalPolicy();
        this.requireUsableTables();
        this.requireUsableArchivePrefix();
        this.requireRetentionOnlyForCreatedArchiveBucket();
        this.requireWholeDaysOfRetention();
    }

    private requireSynthTimeArchiveBucket(): void {
        const { archiveBucket } = this.props;
        if (archiveBucket !== undefined) {
            new SynthTimeResources(this.scope).requireBucket('archiveBucket', archiveBucket);
            new ArchiveEncryptionValidator('archiveBucket', archiveBucket).validate();
        }
    }

    private requireSupportedRemovalPolicy(): void {
        const { removalPolicy } = this.props;
        if (removalPolicy !== undefined && !SUPPORTED_REMOVAL_POLICIES.includes(removalPolicy)) {
            throw new Error(`removalPolicy supports only RETAIN or DESTROY but was "${removalPolicy}"`);
        }
    }

    private requireUsableTables(): void {
        const { existingTables } = this.props;
        if (existingTables === undefined) {
            this.requireDeletionProtectionToAllowDestroy();
            this.requireAcknowledgementToLoseRecovery();
        } else {
            new ExistingTablesValidator(existingTables, this.props).validate();
        }
    }

    private requireDeletionProtectionToAllowDestroy(): void {
        const { removalPolicy, deletionProtection } = this.props;
        if (removalPolicy === RemovalPolicy.DESTROY && deletionProtection === true) {
            throw new Error('deletionProtection true contradicts removalPolicy DESTROY, set deletionProtection to false or keep removalPolicy at RETAIN');
        }
    }

    private requireAcknowledgementToLoseRecovery(): void {
        const disabledProtections = new TableRecovery(this.props).disabledProtections();
        if (disabledProtections.length > 0 && this.props.acknowledgeRecoveryLoss !== true) {
            throw new Error(
                `With ${disabledProtections.join(' and ')} off, the tables could not be recovered after a mistaken write or deletion, so set acknowledgeRecoveryLoss to true to accept that`
            );
        }
    }

    private requireUsableArchivePrefix(): void {
        const { archivePrefix } = this.props;
        if (archivePrefix === undefined) {
            return;
        }
        const policyLiteral = new PolicyLiteralValidator('archivePrefix', archivePrefix);
        policyLiteral.requireKnownAtSynthTime();
        this.requireArchivePrefixLayout(archivePrefix);
        policyLiteral.validate();
    }

    private requireArchivePrefixLayout(archivePrefix: string): void {
        if (archivePrefix === '') {
            throw new Error('archivePrefix must not be empty but was ""');
        }
        if (archivePrefix.startsWith('/')) {
            throw new Error(`archivePrefix must not start with "/" but was "${archivePrefix}"`);
        }
        if (!archivePrefix.endsWith('/')) {
            throw new Error(`archivePrefix must end with "/" but was "${archivePrefix}"`);
        }
        const byteLength = Buffer.byteLength(archivePrefix, 'utf8');
        if (byteLength > MAXIMUM_ARCHIVE_PREFIX_BYTES) {
            throw new Error(`archivePrefix must be at most ${MAXIMUM_ARCHIVE_PREFIX_BYTES} bytes in UTF-8 but was ${byteLength} bytes`);
        }
    }

    private requireRetentionOnlyForCreatedArchiveBucket(): void {
        const { archiveBucket, versionExportRetention } = this.props;
        if (archiveBucket !== undefined && versionExportRetention !== undefined) {
            throw new Error('versionExportRetention applies only to the archive bucket crawlio creates, manage lifecycle on your own bucket');
        }
    }

    private requireWholeDaysOfRetention(): void {
        const { versionExportRetention } = this.props;
        if (versionExportRetention === undefined) {
            return;
        }
        if (versionExportRetention.isUnresolved()) {
            throw new Error('versionExportRetention must be a concrete number of days, not an unresolved token');
        }

        const milliseconds = versionExportRetention.toMilliseconds();
        const isWholeDays = milliseconds >= MILLISECONDS_PER_DAY && milliseconds % MILLISECONDS_PER_DAY === 0;
        if (!isWholeDays) {
            throw new Error(`versionExportRetention must be a whole number of days, at least 1 day, but was ${versionExportRetention.toIsoString()}`);
        }
    }
}
