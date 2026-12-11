import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { BundlingImageDockerfile } from './support/BundlingImageDockerfile';

describe('the bundling builder image Dockerfile', () => {
    it('exists beside the bundling sources', () => {
        expect(() => BundlingImageDockerfile.read()).not.toThrow();
    });

    it('contains exactly one FROM instruction', () => {
        expect(BundlingImageDockerfile.read().fromCountProblems()).toEqual([]);
    });

    it('contains no instruction other than FROM', () => {
        expect(BundlingImageDockerfile.read().foreignInstructionProblems()).toEqual([]);
    });

    it('pins no platform on the FROM instruction', () => {
        expect(BundlingImageDockerfile.read().platformFlagProblems()).toEqual([]);
    });

    it('gives the FROM instruction no stage alias', () => {
        expect(BundlingImageDockerfile.read().stageAliasProblems()).toEqual([]);
    });

    it('names exactly the builder image of the default bundling toolchain', () => {
        expect(BundlingImageDockerfile.read().imageMismatchProblems(CRAWLIO_BUNDLING_TOOLCHAIN.builderImage)).toEqual([]);
    });

    it('pins the image by a sha256 digest of 64 lowercase hex characters', () => {
        expect(BundlingImageDockerfile.read().digestPinProblems()).toEqual([]);
    });
});
