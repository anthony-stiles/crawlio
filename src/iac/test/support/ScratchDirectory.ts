import {
    chmodSync,
    closeSync,
    ftruncateSync,
    mkdirSync,
    mkdtempSync,
    openSync,
    readdirSync,
    renameSync,
    rmSync,
    symlinkSync,
    utimesSync,
    writeFileSync
} from 'fs';
import { dirname, join, relative, resolve, sep } from 'path';

const SCRATCH_ROOT = join(__dirname, '..', '..', 'cdk.out', 'test-scratch');

export function isInsideScratch(path: string): boolean {
    return resolve(path).startsWith(`${SCRATCH_ROOT}${sep}`);
}

export class ScratchDirectory {
    static create(name: string): ScratchDirectory {
        mkdirSync(SCRATCH_ROOT, { recursive: true });

        return new ScratchDirectory(mkdtempSync(join(SCRATCH_ROOT, `${name}-`)));
    }

    private constructor(readonly path: string) {}

    resolve(...segments: string[]): string {
        return join(this.path, ...segments);
    }

    write(relativePath: string, content: string | Buffer = ''): string {
        const target = this.resolve(relativePath);
        mkdirSync(dirname(target), { recursive: true });
        writeFileSync(target, content);

        return target;
    }

    writeBytes(relativePath: string, byteCount: number): string {
        return this.write(relativePath, Buffer.alloc(byteCount, 1));
    }

    writeSparse(relativePath: string, byteCount: number): string {
        const target = this.resolve(relativePath);
        mkdirSync(dirname(target), { recursive: true });
        const descriptor = openSync(target, 'w');
        ftruncateSync(descriptor, byteCount);
        closeSync(descriptor);

        return target;
    }

    makeDirectory(relativePath: string): string {
        const target = this.resolve(relativePath);
        mkdirSync(target, { recursive: true });

        return target;
    }

    linkTo(relativePath: string, target: string): string {
        const link = this.resolve(relativePath);
        mkdirSync(dirname(link), { recursive: true });
        symlinkSync(target, link);

        return link;
    }

    delete(relativePath: string): void {
        rmSync(this.resolve(relativePath), { recursive: true, force: true });
    }

    rename(relativePath: string, newRelativePath: string): void {
        const target = this.resolve(newRelativePath);
        mkdirSync(dirname(target), { recursive: true });
        renameSync(this.resolve(relativePath), target);
    }

    touch(relativePath: string, modifiedAt: Date): void {
        utimesSync(this.resolve(relativePath), modifiedAt, modifiedAt);
    }

    makeUnreadable(relativePath: string): void {
        chmodSync(this.resolve(relativePath), 0o000);
    }

    makeReadable(relativePath: string): void {
        chmodSync(this.resolve(relativePath), 0o755);
    }

    entries(): string[] {
        return readdirSync(this.path, { recursive: true, encoding: 'utf8' }).sort();
    }

    files(): string[] {
        return readdirSync(this.path, { recursive: true, withFileTypes: true })
            .filter((entry) => entry.isFile())
            .map((entry) => relative(this.path, join(entry.parentPath, entry.name)))
            .sort();
    }

    remove(): void {
        rmSync(this.path, { recursive: true, force: true });
    }
}
