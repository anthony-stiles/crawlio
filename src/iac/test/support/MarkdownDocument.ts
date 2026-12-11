import { readFileSync } from 'fs';

export interface FencedBlock {
    readonly infoString: string;
    readonly content: string;
    readonly sectionNumber: number | undefined;
}

const FENCE = '```';
const SECTION_HEADING = /^## (\d+)\./;
const ANY_SECTION_HEADING = /^## /;

class OpenFence {
    private readonly lines: string[] = [];

    constructor(private readonly infoString: string, private readonly sectionNumber: number | undefined) {}

    add(line: string): void {
        this.lines.push(line);
    }

    close(): FencedBlock {
        return { infoString: this.infoString, content: this.lines.join('\n'), sectionNumber: this.sectionNumber };
    }
}

export class MarkdownDocument {
    static read(path: string): MarkdownDocument {
        return new MarkdownDocument(readFileSync(path, 'utf8'));
    }

    constructor(private readonly text: string) {}

    get fencedBlocks(): FencedBlock[] {
        const blocks: FencedBlock[] = [];
        let sectionNumber: number | undefined;
        let openFence: OpenFence | undefined;

        for (const line of this.text.split('\n')) {
            if (openFence === undefined && line.startsWith(FENCE)) {
                openFence = new OpenFence(line.slice(FENCE.length).trimStart().trimEnd(), sectionNumber);
            } else if (openFence !== undefined && line.trimStart().trimEnd() === FENCE) {
                blocks.push(openFence.close());
                openFence = undefined;
            } else if (openFence !== undefined) {
                openFence.add(line);
            } else if (ANY_SECTION_HEADING.test(line)) {
                sectionNumber = this.sectionNumberOf(line);
            }
        }
        if (openFence !== undefined) {
            throw new Error('The document ends inside an unterminated fenced block');
        }

        return blocks;
    }

    private sectionNumberOf(heading: string): number | undefined {
        const [, number] = SECTION_HEADING.exec(heading) ?? [];

        return number === undefined ? undefined : Number(number);
    }
}
