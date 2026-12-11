import { spawnSync } from 'child_process';
import { DockerDaemonProbe } from './DockerSuitePolicy';

export class SpawnedDockerDaemon implements DockerDaemonProbe {
    isReachable(): boolean {
        return spawnSync('docker', ['info'], { stdio: 'ignore' }).status === 0;
    }
}
