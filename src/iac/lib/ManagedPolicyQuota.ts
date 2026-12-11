import { INLINE_POLICIES_SIZE_LIMIT, MANAGED_POLICY_SIZE_LIMIT } from './IamSizeLimits';

const DEFAULT_QUOTA = 10;
const MINIMUM_QUOTA = 1;
const MAXIMUM_QUOTA = 20;
const AWS_MANAGED_POLICIES_PER_ROLE = 1;

export class ManagedPolicyQuota {
    readonly value: number;

    constructor(requested: number | undefined) {
        this.value = requested ?? DEFAULT_QUOTA;
        if (!Number.isInteger(this.value) || this.value < MINIMUM_QUOTA || this.value > MAXIMUM_QUOTA) {
            throw new Error(`managedPolicyQuota must be an integer from ${MINIMUM_QUOTA} to ${MAXIMUM_QUOTA} but was ${requested}`);
        }
    }

    get packedPolicyLimit(): number {
        return this.value - AWS_MANAGED_POLICIES_PER_ROLE;
    }

    overflowError(functionName: string): Error {
        return new Error(
            `The permissions of the ${functionName} function do not fit within managedPolicyQuota ${this.value}: ` +
                `its role can hold ${INLINE_POLICIES_SIZE_LIMIT} characters of inline policy and ${this.packedPolicyLimit} managed policies of ` +
                `${MANAGED_POLICY_SIZE_LIMIT} characters next to the AWS managed execution policy. ` +
                `Raise managedPolicyQuota up to ${MAXIMUM_QUOTA} once the account quota for managed policies per role allows it, ` +
                'or split the catalog into disjoint deployments by database group: each group gets its own Crawlio construct, ' +
                'with its own role, queue and config, and an SNS subscription filtered on the key prefix of its databases.'
        );
    }
}
