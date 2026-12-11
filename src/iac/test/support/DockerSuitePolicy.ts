export interface DockerDaemonProbe {
    isReachable(): boolean;
}

export type DockerSuiteAction = 'skip' | 'run' | 'fail';

export class DockerSuitePolicy {
    static readonly SWITCH = 'CRAWLIO_DOCKER_TESTS';
    static readonly REQUESTED_VALUE = '1';
    static readonly UNREACHABLE_MESSAGE =
        `${DockerSuitePolicy.SWITCH}=${DockerSuitePolicy.REQUESTED_VALUE} asks for the Docker suites, but the Docker daemon is not reachable ('docker info' failed). ` +
        `Start Docker (for example Docker Desktop or the docker service) and run the tests again, or unset ${DockerSuitePolicy.SWITCH} to skip the Docker suites.`;

    constructor(
        private readonly environment: NodeJS.ProcessEnv,
        private readonly daemon: DockerDaemonProbe
    ) {}

    action(): DockerSuiteAction {
        if (this.environment[DockerSuitePolicy.SWITCH] !== DockerSuitePolicy.REQUESTED_VALUE) {
            return 'skip';
        }

        return this.daemon.isReachable() ? 'run' : 'fail';
    }
}
