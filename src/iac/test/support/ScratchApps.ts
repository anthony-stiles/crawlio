import { App } from 'aws-cdk-lib';
import { ScratchDirectory } from './ScratchDirectory';

export class ScratchApps {
    static create(name: string): ScratchApps {
        return new ScratchApps(ScratchDirectory.create(name));
    }

    private createdAppCount = 0;

    private constructor(private readonly scratch: ScratchDirectory) {}

    newApp(context: Record<string, unknown> = {}): App {
        this.createdAppCount += 1;

        return new App({ context, outdir: this.scratch.resolve(`app${this.createdAppCount}`) });
    }

    remove(): void {
        this.scratch.remove();
    }
}
