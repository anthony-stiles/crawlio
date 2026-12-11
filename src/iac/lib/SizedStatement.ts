import { PolicyStatement } from 'aws-cdk-lib/aws-iam';

export interface SizedResource {
    readonly arn: string;
    readonly size: number;
}

export class SizedStatement {
    constructor(
        readonly order: number,
        private readonly statement: PolicyStatement,
        private readonly fixedSize: number,
        readonly resources: readonly SizedResource[]
    ) {}

    get totalSize(): number {
        return this.fixedSize + this.sizeOf(this.resources);
    }

    get hasResources(): boolean {
        return this.resources.length > 0;
    }

    fitsWhole(free: number): boolean {
        return this.totalSize <= free;
    }

    fittingResourceCount(free: number, pending: readonly SizedResource[]): number {
        let budget = free - this.fixedSize;
        let count = 0;
        while (count < pending.length && pending[count].size <= budget) {
            budget -= pending[count].size;
            count += 1;
        }

        return count;
    }

    sizeOfPiece(pieceResources: readonly SizedResource[]): number {
        return this.fixedSize + this.sizeOf(pieceResources);
    }

    pieceOf(pieceResources: readonly SizedResource[]): PolicyStatement {
        if (pieceResources.length === this.resources.length) {
            return this.statement;
        }

        return PolicyStatement.fromJson({ ...this.statement.toStatementJson(), Resource: pieceResources.map(({ arn }) => arn) });
    }

    private sizeOf(sized: readonly SizedResource[]): number {
        return sized.reduce((total, { size }) => total + size, 0);
    }
}
