import { Duration, Stack } from 'aws-cdk-lib';
import { ManagedPolicy, PolicyStatement, Role, ServicePrincipal } from 'aws-cdk-lib/aws-iam';
import { Architecture, Code, Function as LambdaFunction, Runtime } from 'aws-cdk-lib/aws-lambda';
import { LogGroup, RetentionDays } from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import { CrawlioPermissions } from './CrawlioPermissions';
import {
    APPLY_PARTITION_TIMEOUT,
    INGEST_TIMEOUT,
    LIST_TABLES_TIMEOUT,
    PLAN_TABLE_TIMEOUT,
    SUMMARIZE_RUN_TIMEOUT
} from './CrawlioTimeouts';
import { FunctionRoleLimits } from './FunctionRoleLimits';
import { LaterGrantsReserve } from './LaterGrantsReserve';
import { ManagedPolicyQuota } from './ManagedPolicyQuota';
import { RolePolicyPacker } from './RolePolicyPacker';
import { WorstCasePolicySize } from './WorstCasePolicySize';

const INGEST_HANDLER = 'crawlio.handlers.ingest.handler';
const LIST_TABLES_HANDLER = 'crawlio.handlers.reconcile.list_tables';
const PLAN_TABLE_HANDLER = 'crawlio.handlers.reconcile.plan_table';
const APPLY_PARTITION_HANDLER = 'crawlio.handlers.reconcile.apply_partition';
const SUMMARIZE_RUN_HANDLER = 'crawlio.handlers.reconcile.summarize_run';
const LAMBDA_BASIC_EXECUTION_POLICY = 'service-role/AWSLambdaBasicExecutionRole';
const LOG_RETENTION = RetentionDays.ONE_MONTH;
const CDK_ARN_SIZE_ESTIMATE_CONTEXT_KEY = '@aws-cdk/aws-iam.arnSizeEstimate';
const NO_ARN_SIZE_ESTIMATE = 0;

export interface CrawlioFunctionsProps {
    readonly code: Code;
    readonly memorySize: number;
    readonly managedPolicyQuota: ManagedPolicyQuota;
    readonly environment: Readonly<Record<string, string>>;
    readonly permissions: CrawlioPermissions;
}

interface FunctionDefinition {
    readonly name: string;
    readonly label: string;
    readonly handler: string;
    readonly timeout: Duration;
    readonly permissions: PolicyStatement[];
}

export class CrawlioFunctions extends Construct {
    readonly ingest: LambdaFunction;
    readonly listTables: LambdaFunction;
    readonly planTable: LambdaFunction;
    readonly applyPartition: LambdaFunction;
    readonly summarizeRun: LambdaFunction;
    private readonly size: WorstCasePolicySize;
    private readonly packer: RolePolicyPacker;

    constructor(scope: Construct, id: string, private readonly props: CrawlioFunctionsProps) {
        super(scope, id);

        this.disableCdkPolicySplitting();
        this.size = new WorstCasePolicySize(Stack.of(this));
        this.packer = new RolePolicyPacker(this.size, props.managedPolicyQuota, new LaterGrantsReserve(this.size).characters);
        const { permissions } = props;
        this.ingest = this.createFunction({
            name: 'Ingest',
            label: 'ingest',
            handler: INGEST_HANDLER,
            timeout: INGEST_TIMEOUT,
            permissions: permissions.ingest()
        });
        this.listTables = this.createFunction({
            name: 'ListTables',
            label: 'list_tables',
            handler: LIST_TABLES_HANDLER,
            timeout: LIST_TABLES_TIMEOUT,
            permissions: permissions.listTables()
        });
        this.planTable = this.createFunction({
            name: 'PlanTable',
            label: 'plan_table',
            handler: PLAN_TABLE_HANDLER,
            timeout: PLAN_TABLE_TIMEOUT,
            permissions: permissions.planTable()
        });
        this.applyPartition = this.createFunction({
            name: 'ApplyPartition',
            label: 'apply_partition',
            handler: APPLY_PARTITION_HANDLER,
            timeout: APPLY_PARTITION_TIMEOUT,
            permissions: permissions.applyPartition()
        });
        this.summarizeRun = this.createFunction({
            name: 'SummarizeRun',
            label: 'summarize_run',
            handler: SUMMARIZE_RUN_HANDLER,
            timeout: SUMMARIZE_RUN_TIMEOUT,
            permissions: permissions.summarizeRun()
        });
    }

    private disableCdkPolicySplitting(): void {
        this.node.setContext(CDK_ARN_SIZE_ESTIMATE_CONTEXT_KEY, NO_ARN_SIZE_ESTIMATE);
    }

    private createFunction({ name, label, handler, timeout, permissions }: FunctionDefinition): LambdaFunction {
        return new LambdaFunction(this, `${name}Function`, {
            runtime: Runtime.PYTHON_3_14,
            architecture: Architecture.ARM_64,
            code: this.props.code,
            handler,
            timeout,
            memorySize: this.props.memorySize,
            environment: this.props.environment,
            role: this.createRole(name, label, permissions),
            logGroup: this.createLogGroup(name)
        });
    }

    private createRole(name: string, label: string, permissions: PolicyStatement[]): Role {
        const basicExecution = ManagedPolicy.fromAwsManagedPolicyName(LAMBDA_BASIC_EXECUTION_POLICY);
        const role = new Role(this, `${name}Role`, {
            assumedBy: new ServicePrincipal('lambda.amazonaws.com'),
            managedPolicies: [basicExecution]
        });
        const packed = this.packer.pack(label, permissions);
        packed.inline.forEach((statement) => role.addToPrincipalPolicy(statement));
        packed.managed.forEach(
            (statements, index) => new ManagedPolicy(role, `PackedOverflowPolicy${index + 1}`, { roles: [role], statements: [...statements]})
        );
        role.node.addValidation(new FunctionRoleLimits(label, role, this.size, this.props.managedPolicyQuota));

        return role;
    }

    private createLogGroup(name: string): LogGroup {
        return new LogGroup(this, `${name}LogGroup`, { retention: LOG_RETENTION });
    }
}
