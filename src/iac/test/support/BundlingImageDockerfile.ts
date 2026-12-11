import { existsSync, readFileSync } from 'fs';
import { join } from 'path';

const DOCKERFILE_PATH = 'src/iac/bundling/Dockerfile';
const BUILDER_IMAGE_CONSTANT = 'CRAWLIO_BUNDLING_TOOLCHAIN.builderImage in src/iac/lib/BundlingToolchain.ts';
const UPDATE_TOGETHER = `Update ${DOCKERFILE_PATH} and ${BUILDER_IMAGE_CONSTANT} together so both name the same image.`;
const DOCKERFILE_LOCATION = join(__dirname, '..', '..', 'bundling', 'Dockerfile');
const PINNED_BY_DIGEST = /@sha256:[0-9a-f]{64}$/;
const FROM_KEYWORD = /^from$/i;
const PLATFORM_FLAG = /^--platform\b/i;
const FLAG_PREFIX = '--';
const COMMENT_PREFIX = '#';

interface FromInstruction {
    readonly line: string;
    readonly flags: readonly string[];
    readonly image: string;
    readonly trailingWords: readonly string[];
}

export class BundlingImageDockerfile {
    static read(): BundlingImageDockerfile {
        if (!existsSync(DOCKERFILE_LOCATION)) {
            throw new Error(
                `${DOCKERFILE_PATH} does not exist. Create it with a single FROM line naming ${BUILDER_IMAGE_CONSTANT}, and keep the two in sync.`
            );
        }

        return new BundlingImageDockerfile(readFileSync(DOCKERFILE_LOCATION, 'utf8'));
    }

    private constructor(private readonly text: string) {}

    fromCountProblems(): string[] {
        const count = this.fromInstructions.length;

        return count === 1 ? [] : [`${DOCKERFILE_PATH} must contain exactly one FROM instruction but has ${count}. ${UPDATE_TOGETHER}`];
    }

    foreignInstructionProblems(): string[] {
        return this.instructionLines
            .filter((line) => !FROM_KEYWORD.test(this.keywordOf(line)))
            .map((line) => `${DOCKERFILE_PATH} may contain only a FROM instruction but has "${line}". ${UPDATE_TOGETHER}`);
    }

    platformFlagProblems(): string[] {
        return this.fromInstructions
            .filter(({ flags }) => flags.some((flag) => PLATFORM_FLAG.test(flag)))
            .map(({ line }) => `${DOCKERFILE_PATH} must not pin a platform but has "${line}". ${UPDATE_TOGETHER}`);
    }

    stageAliasProblems(): string[] {
        return this.fromInstructions
            .filter(({ trailingWords }) => trailingWords.length > 0)
            .map(({ line }) => `${DOCKERFILE_PATH} must name only the image, without an AS alias, but has "${line}". ${UPDATE_TOGETHER}`);
    }

    imageMismatchProblems(builderImage: string): string[] {
        return this.problemsWithImages(
            (image) => image !== builderImage,
            (image) => `${DOCKERFILE_PATH} names "${image}" but ${BUILDER_IMAGE_CONSTANT} is "${builderImage}"`
        );
    }

    digestPinProblems(): string[] {
        return this.problemsWithImages(
            (image) => !PINNED_BY_DIGEST.test(image),
            (image) => `${DOCKERFILE_PATH} names "${image}", which is not pinned by @sha256: followed by 64 lowercase hex characters`
        );
    }

    private problemsWithImages(isWrong: (image: string) => boolean, describe: (image: string) => string): string[] {
        const images = this.fromInstructions.map(({ image }) => image);
        if (images.length === 0) {
            return [`${DOCKERFILE_PATH} has no FROM instruction naming an image. ${UPDATE_TOGETHER}`];
        }

        return images.filter(isWrong).map((image) => `${describe(image)}. ${UPDATE_TOGETHER}`);
    }

    private get instructionLines(): string[] {
        return this.text
            .split(/\r?\n/)
            .map((line) => line.trimStart().trimEnd())
            .filter((line) => line !== '' && !line.startsWith(COMMENT_PREFIX));
    }

    private get fromInstructions(): FromInstruction[] {
        return this.instructionLines.filter((line) => FROM_KEYWORD.test(this.keywordOf(line))).map((line) => this.parseFrom(line));
    }

    private keywordOf(line: string): string {
        return line.split(/\s+/)[0];
    }

    private parseFrom(line: string): FromInstruction {
        const [, ...words] = line.split(/\s+/);
        const [image = '', ...trailingWords] = words.filter((word) => !word.startsWith(FLAG_PREFIX));

        return { line, flags: words.filter((word) => word.startsWith(FLAG_PREFIX)), image, trailingWords };
    }
}
