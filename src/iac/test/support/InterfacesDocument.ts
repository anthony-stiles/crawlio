import { join } from 'path';
import { DynamoDbContractBlock } from './DynamoDbContractBlock';
import { IamContractBlock } from './IamContractBlock';
import { FencedBlock, MarkdownDocument } from './MarkdownDocument';

export interface BlockSpecification {
    readonly tag: string;
    readonly infoString: string;
    readonly sectionNumber: number;
}

export const IAM_BLOCK: BlockSpecification = { tag: 'crawlio-iam', infoString: 'json crawlio-iam', sectionNumber: 3 };
export const DYNAMODB_BLOCK: BlockSpecification = { tag: 'crawlio-dynamodb', infoString: 'json crawlio-dynamodb', sectionNumber: 4 };

const INTERFACES_FILE = join(__dirname, '..', '..', '..', '..', 'documentation', 'architecture', 'interfaces.md');

export class InterfacesDocument {
    static read(): InterfacesDocument {
        return new InterfacesDocument(MarkdownDocument.read(INTERFACES_FILE));
    }

    private constructor(private readonly markdown: MarkdownDocument) {}

    blocksTagged({ tag }: BlockSpecification): FencedBlock[] {
        return this.markdown.fencedBlocks.filter(({ infoString }) => infoString.split(/\s+/).includes(tag));
    }

    iamBlock(): IamContractBlock {
        return IamContractBlock.parse(this.onlyBlock(IAM_BLOCK).content);
    }

    dynamoDbBlock(): DynamoDbContractBlock {
        return DynamoDbContractBlock.parse(this.onlyBlock(DYNAMODB_BLOCK).content);
    }

    private onlyBlock(specification: BlockSpecification): FencedBlock {
        const blocks = this.blocksTagged(specification);
        if (blocks.length !== 1) {
            throw new Error(
                `interfaces.md section ${specification.sectionNumber} must carry exactly one fenced "${specification.infoString}" block but the document has ${blocks.length}`
            );
        }

        return blocks[0];
    }
}
