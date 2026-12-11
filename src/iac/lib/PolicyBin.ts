import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { EMPTY_POLICY_DOCUMENT_SIZE } from './WorstCasePolicySize';

interface PlacedStatement {
    readonly order: number;
    readonly statement: PolicyStatement;
}

export class PolicyBin {
    private used = EMPTY_POLICY_DOCUMENT_SIZE;
    private readonly placed: PlacedStatement[] = [];

    constructor(private readonly capacity: number) {}

    get free(): number {
        return this.capacity - this.used;
    }

    get statements(): PolicyStatement[] {
        return [...this.placed].sort((first, second) => first.order - second.order).map(({ statement }) => statement);
    }

    place(order: number, statement: PolicyStatement, size: number): void {
        this.placed.push({ order, statement });
        this.used += size;
    }
}
