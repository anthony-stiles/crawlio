import { DockerDaemonProbe, DockerSuitePolicy } from './support/DockerSuitePolicy';

class FakeDockerDaemon implements DockerDaemonProbe {
    probeCount = 0;

    constructor(private readonly reachable: boolean) {}

    isReachable(): boolean {
        this.probeCount += 1;

        return this.reachable;
    }
}

const REACHABLE = true;
const UNREACHABLE = false;
const NOT_REQUESTED_VALUES = ['', '0', 'true', 'yes', ' 1'];

function policyFor(environment: NodeJS.ProcessEnv, daemon: DockerDaemonProbe): DockerSuitePolicy {
    return new DockerSuitePolicy(environment, daemon);
}

describe('DockerSuitePolicy', () => {
    describe('given CRAWLIO_DOCKER_TESTS is not set', () => {
        it('skips the Docker suites when Docker is reachable', () => {
            expect(policyFor({}, new FakeDockerDaemon(REACHABLE)).action()).toBe('skip');
        });

        it('skips the Docker suites when Docker is unreachable', () => {
            expect(policyFor({}, new FakeDockerDaemon(UNREACHABLE)).action()).toBe('skip');
        });

        it('does not probe the Docker daemon', () => {
            const daemon = new FakeDockerDaemon(REACHABLE);

            policyFor({}, daemon).action();

            expect(daemon.probeCount).toBe(0);
        });
    });

    describe('given CRAWLIO_DOCKER_TESTS is set to a value other than 1', () => {
        it.each(NOT_REQUESTED_VALUES)('skips the Docker suites for %p without probing the daemon', (value) => {
            const daemon = new FakeDockerDaemon(UNREACHABLE);

            const action = policyFor({ CRAWLIO_DOCKER_TESTS: value }, daemon).action();

            expect(action).toBe('skip');
            expect(daemon.probeCount).toBe(0);
        });
    });

    describe('given CRAWLIO_DOCKER_TESTS=1', () => {
        it('runs the Docker suites when Docker is reachable', () => {
            expect(policyFor({ CRAWLIO_DOCKER_TESTS: '1' }, new FakeDockerDaemon(REACHABLE)).action()).toBe('run');
        });

        it('fails the Docker suites when Docker is unreachable', () => {
            expect(policyFor({ CRAWLIO_DOCKER_TESTS: '1' }, new FakeDockerDaemon(UNREACHABLE)).action()).toBe('fail');
        });

        it('probes the Docker daemon once', () => {
            const daemon = new FakeDockerDaemon(REACHABLE);

            policyFor({ CRAWLIO_DOCKER_TESTS: '1' }, daemon).action();

            expect(daemon.probeCount).toBe(1);
        });

        it('reads the environment it was given, not the one of the process', () => {
            const daemon = new FakeDockerDaemon(REACHABLE);

            expect(policyFor({ CRAWLIO_DOCKER_TESTS: '1', OTHER: '1' }, daemon).action()).toBe('run');
            expect(policyFor({ OTHER: '1' }, daemon).action()).toBe('skip');
        });
    });

    describe('the message for unreachable Docker', () => {
        it('names the variable that asked for the Docker suites', () => {
            expect(DockerSuitePolicy.UNREACHABLE_MESSAGE).toContain('CRAWLIO_DOCKER_TESTS=1');
        });

        it('says how to start Docker', () => {
            expect(DockerSuitePolicy.UNREACHABLE_MESSAGE).toMatch(/Start Docker/);
        });

        it('says how to skip the Docker suites', () => {
            expect(DockerSuitePolicy.UNREACHABLE_MESSAGE).toContain('unset CRAWLIO_DOCKER_TESTS');
        });
    });
});
