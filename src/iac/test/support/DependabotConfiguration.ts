import { existsSync, readdirSync, readFileSync } from 'fs';
import { basename, dirname, join, resolve } from 'path';

const CONFIGURATION_PATH = '.github/dependabot.yml';
const DOCKER_ECOSYSTEM = 'docker';
const ECOSYSTEM_KEY = 'package-ecosystem';
const DIRECTORY_KEY = 'directory';
const UPDATES_KEY_LINE = /^updates:\s*(?:#.*)?$/;
const TOP_LEVEL_KEY_LINE = /^(?!-\s)[^\s#]/;
const LIST_ITEM_LINE = /^(\s*)-\s/;
const KEY_VALUE_LINE = /^(\s*)([\w-]+):\s*(.*)$/;
const TRAILING_COMMENT = /\s+#.*$/;
const SURROUNDING_QUOTES = /^(['"])(.*)\1$/;
const POINT_AT_BUILDER_IMAGE = 'Point it at the directory holding the bundling builder image Dockerfile.';

class UpdateEntry {
    private readonly values = new Map<string, string>();
    private readonly keyIndent: number;

    constructor(itemLine: string) {
        const withoutDash = itemLine.replace('-', ' ');
        this.keyIndent = withoutDash.length - withoutDash.trimStart().length;
        this.add(withoutDash);
    }

    get ecosystem(): string | undefined {
        return this.values.get(ECOSYSTEM_KEY);
    }

    get directory(): string | undefined {
        return this.values.get(DIRECTORY_KEY);
    }

    add(line: string): void {
        const keyValue = KEY_VALUE_LINE.exec(line);
        if (keyValue !== null && keyValue[1].length === this.keyIndent) {
            this.values.set(keyValue[2], this.unquoted(keyValue[3].replace(TRAILING_COMMENT, '').trimStart().trimEnd()));
        }
    }

    private unquoted(value: string): string {
        return SURROUNDING_QUOTES.exec(value)?.[2] ?? value;
    }
}

export class DependabotConfiguration {
    static read(repositoryRoot: string): DependabotConfiguration {
        const location = join(repositoryRoot, CONFIGURATION_PATH);
        if (!existsSync(location)) {
            throw new Error(`${CONFIGURATION_PATH} does not exist. Create it with a docker entry for the bundling builder image Dockerfile.`);
        }

        return new DependabotConfiguration(repositoryRoot, readFileSync(location, 'utf8'));
    }

    constructor(private readonly repositoryRoot: string, private readonly text: string) {}

    dockerEntryCountProblems(): string[] {
        const count = this.dockerEntries.length;

        return count === 1 ? [] : [`${CONFIGURATION_PATH} must contain exactly one ${DOCKER_ECOSYSTEM} entry but has ${count}. ${POINT_AT_BUILDER_IMAGE}`];
    }

    dockerDirectoryProblems(dockerfilePath: string): string[] {
        if (this.dockerEntries.length === 0) {
            return [`${CONFIGURATION_PATH} has no ${DOCKER_ECOSYSTEM} entry for ${dockerfilePath}. ${POINT_AT_BUILDER_IMAGE}`];
        }

        return this.dockerEntries.flatMap(({ directory }) => this.directoryProblems(directory, dockerfilePath));
    }

    private directoryProblems(directory: string | undefined, dockerfilePath: string): string[] {
        if (directory === undefined) {
            return [`${CONFIGURATION_PATH} has a ${DOCKER_ECOSYSTEM} entry without a ${DIRECTORY_KEY}. ${POINT_AT_BUILDER_IMAGE}`];
        }
        const namedDirectory = this.fromRepositoryRoot(directory);
        const holdingDirectory = this.fromRepositoryRoot(dirname(dockerfilePath));
        if (namedDirectory !== holdingDirectory) {
            return [`${CONFIGURATION_PATH} ${DOCKER_ECOSYSTEM} entry names "${directory}" but ${dockerfilePath} is in "/${dirname(dockerfilePath)}". ${POINT_AT_BUILDER_IMAGE}`];
        }
        const holdsDockerfile = existsSync(namedDirectory) && readdirSync(namedDirectory).includes(basename(dockerfilePath));

        return holdsDockerfile ? [] : [`${CONFIGURATION_PATH} ${DOCKER_ECOSYSTEM} entry names "${directory}", which does not hold ${basename(dockerfilePath)}. ${POINT_AT_BUILDER_IMAGE}`];
    }

    private fromRepositoryRoot(directory: string): string {
        return resolve(join(this.repositoryRoot, directory));
    }

    private get dockerEntries(): UpdateEntry[] {
        return this.updateEntries.filter(({ ecosystem }) => ecosystem === DOCKER_ECOSYSTEM);
    }

    private get updateEntries(): UpdateEntry[] {
        const entries: UpdateEntry[] = [];
        let itemIndent: number | undefined;

        for (const line of this.updatesLines) {
            const itemIndentOfLine = LIST_ITEM_LINE.exec(line)?.[1].length;
            itemIndent ??= itemIndentOfLine;
            if (itemIndentOfLine !== undefined && itemIndentOfLine === itemIndent) {
                entries.push(new UpdateEntry(line));
            } else {
                entries.at(-1)?.add(line);
            }
        }

        return entries;
    }

    private get updatesLines(): string[] {
        const lines = this.text.split(/\r?\n/);
        const updatesKeyIndex = lines.findIndex((line) => UPDATES_KEY_LINE.test(line));
        if (updatesKeyIndex === -1) {
            return [];
        }
        const afterUpdatesKey = lines.slice(updatesKeyIndex + 1);
        const nextTopLevelKey = afterUpdatesKey.findIndex((line) => TOP_LEVEL_KEY_LINE.test(line));

        return nextTopLevelKey === -1 ? afterUpdatesKey : afterUpdatesKey.slice(0, nextTopLevelKey);
    }
}
