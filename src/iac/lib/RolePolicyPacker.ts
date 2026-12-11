import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { INLINE_POLICIES_SIZE_LIMIT, MANAGED_POLICY_SIZE_LIMIT } from './IamSizeLimits';
import { ManagedPolicyQuota } from './ManagedPolicyQuota';
import { PolicyBin } from './PolicyBin';
import { SizedStatement } from './SizedStatement';
import { WorstCasePolicySize } from './WorstCasePolicySize';

const DEFAULT_LATER_GRANTS_RESERVE = 1024;

export interface PackedPolicies {
    readonly inline: readonly PolicyStatement[];
    readonly managed: readonly (readonly PolicyStatement[])[];
}

export class RolePolicyPacker {
    private readonly inlineCapacity: number;

    constructor(
        private readonly size: WorstCasePolicySize,
        private readonly quota: ManagedPolicyQuota,
        laterGrantsReserve: number = DEFAULT_LATER_GRANTS_RESERVE
    ) {
        this.inlineCapacity = INLINE_POLICIES_SIZE_LIMIT - laterGrantsReserve;
    }

    pack(functionName: string, statements: readonly PolicyStatement[]): PackedPolicies {
        const bins = [new PolicyBin(this.inlineCapacity)];
        this.smallestFirst(statements).forEach((statement) => this.pour(functionName, statement, bins));
        const [inline, ...managed] = bins;

        return { inline: inline.statements, managed: managed.map((bin) => bin.statements) };
    }

    private smallestFirst(statements: readonly PolicyStatement[]): SizedStatement[] {
        return statements
            .map((statement, order) => this.sized(statement, order))
            .sort((first, second) => first.totalSize - second.totalSize);
    }

    private sized(statement: PolicyStatement, order: number): SizedStatement {
        const resources = statement.resources.map((arn) => ({ arn, size: this.size.ofResource(arn) }));

        return new SizedStatement(order, statement, this.size.ofStatementWithoutResources(statement), resources);
    }

    private pour(functionName: string, statement: SizedStatement, bins: PolicyBin[]): void {
        if (statement.hasResources) {
            this.splitAcrossPolicies(functionName, statement, bins);
        } else {
            this.placeWhole(functionName, statement, bins);
        }
    }

    private splitAcrossPolicies(functionName: string, statement: SizedStatement, bins: PolicyBin[]): void {
        let pending = statement.resources;
        for (let position = 0; pending.length > 0; position += 1) {
            const bin = this.binAt(functionName, bins, position);
            const count = statement.fittingResourceCount(bin.free, pending);
            if (count > 0) {
                const piece = pending.slice(0, count);
                bin.place(statement.order, statement.pieceOf(piece), statement.sizeOfPiece(piece));
                pending = pending.slice(count);
            }
        }
    }

    private placeWhole(functionName: string, statement: SizedStatement, bins: PolicyBin[]): void {
        for (let position = 0; ; position += 1) {
            const bin = this.binAt(functionName, bins, position);
            if (statement.fitsWhole(bin.free)) {
                bin.place(statement.order, statement.pieceOf(statement.resources), statement.totalSize);

                return;
            }
        }
    }

    private binAt(functionName: string, bins: PolicyBin[], position: number): PolicyBin {
        if (position > this.quota.packedPolicyLimit) {
            throw this.quota.overflowError(functionName);
        }
        if (position === bins.length) {
            bins.push(new PolicyBin(MANAGED_POLICY_SIZE_LIMIT));
        }

        return bins[position];
    }
}
