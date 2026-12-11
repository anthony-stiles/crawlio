import { Token } from 'aws-cdk-lib';
import { IBucket } from 'aws-cdk-lib/aws-s3';
import { PolicyLiteralValidator } from './PolicyLiteralValidator';

const ACCOUNT_ID = /^[0-9]{12}$/;
const OMIT_OWNER_ACCOUNT =
    'omit ownerAccount to use the stack account, or supply a 12 digit literal through props or CDK context, never a CfnParameter or an explicit Aws.ACCOUNT_ID';

export class BucketOwnerAccount {
    constructor(
        private readonly bucket: IBucket,
        private readonly stackAccount: string
    ) {}

    resolve(ownerAccount: string | undefined): string {
        if (ownerAccount === undefined) {
            return this.accountOfBucketOrStack();
        }
        this.requireAccountId(ownerAccount);

        return ownerAccount;
    }

    private accountOfBucketOrStack(): string {
        const { account } = this.bucket.env;

        return Token.isUnresolved(account) ? this.stackAccount : account;
    }

    private requireAccountId(ownerAccount: string): void {
        new PolicyLiteralValidator('ownerAccount', ownerAccount, OMIT_OWNER_ACCOUNT).requireKnownAtSynthTime();
        if (!ACCOUNT_ID.test(ownerAccount)) {
            throw new Error(`ownerAccount must be a 12 digit AWS account id, but was "${ownerAccount}"`);
        }
    }
}
