import { spawnSync } from 'child_process';
import { SpawnedDockerDaemon } from './support/SpawnedDockerDaemon';
import { neverStartedProcess, spawnedProcess } from './support/SpawnedProcesses';

jest.mock('child_process');

const spawnSyncMock = jest.mocked(spawnSync);

describe('SpawnedDockerDaemon', () => {
    beforeEach(() => {
        spawnSyncMock.mockReset();
    });

    it('is reachable when docker info succeeds', () => {
        spawnSyncMock.mockReturnValue(spawnedProcess({ status: 0 }));

        expect(new SpawnedDockerDaemon().isReachable()).toBe(true);
        expect(spawnSyncMock).toHaveBeenCalledWith('docker', ['info'], expect.anything());
    });

    it('is unreachable when docker info fails because the daemon is down', () => {
        spawnSyncMock.mockReturnValue(spawnedProcess({ status: 1 }));

        expect(new SpawnedDockerDaemon().isReachable()).toBe(false);
    });

    it('is unreachable when the docker command is not installed', () => {
        spawnSyncMock.mockReturnValue(neverStartedProcess(new Error('spawnSync docker ENOENT')));

        expect(new SpawnedDockerDaemon().isReachable()).toBe(false);
    });
});
