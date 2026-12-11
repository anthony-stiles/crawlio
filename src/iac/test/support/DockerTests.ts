import { DockerSuiteAction, DockerSuitePolicy } from './DockerSuitePolicy';
import { SpawnedDockerDaemon } from './SpawnedDockerDaemon';

type SuiteDefinition = (name: string, defineSuite: () => void) => void;

function suiteFailingBecauseDockerIsUnreachable(name: string): void {
    describe(name, () => {
        it('needs a reachable Docker daemon', () => {
            throw new Error(DockerSuitePolicy.UNREACHABLE_MESSAGE);
        });
    });
}

const DEFINITIONS: Record<DockerSuiteAction, SuiteDefinition> = {
    run: describe,
    skip: describe.skip,
    fail: suiteFailingBecauseDockerIsUnreachable
};

export const describeWithDocker = DEFINITIONS[new DockerSuitePolicy(process.env, new SpawnedDockerDaemon()).action()];
