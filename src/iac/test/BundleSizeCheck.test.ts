import { BundleSizeCheck } from '../scripts/BundleSizeCheck';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';

const MEBIBYTE = 1024 * 1024;
const DEFAULT_LIMIT_BYTES = 241_172_480;
const SMALL_LIMIT_BYTES = 100;
const LARGE_FILE_BYTES = 5000;
const itWhenPermissionsApply = process.getuid?.() === 0 ? it.skip : it;

describe('BundleSizeCheck', () => {
    let directory: ScratchDirectory;
    let outside: ScratchDirectory;

    beforeEach(() => {
        directory = ScratchDirectory.create('bundle-size');
        outside = ScratchDirectory.create('bundle-size-outside');
    });

    afterEach(() => {
        directory.remove();
        outside.remove();
    });

    describe('the default limit', () => {
        it('is 230 MiB', () => {
            expect(BundleSizeCheck.LIMIT_BYTES).toBe(230 * MEBIBYTE);
        });

        it('is applied when no limit is given', () => {
            directory.writeBytes('file.bin', 10);

            expect(new BundleSizeCheck().verdict(directory.path)).toEqual({ withinLimit: true, bytes: 10, limitBytes: 230 * MEBIBYTE });
        });
    });

    describe('measuring a directory', () => {
        it('counts nothing in an empty directory', () => {
            expect(new BundleSizeCheck().measure(directory.path)).toBe(0);
        });

        it('counts nothing in a tree of empty directories and empty files', () => {
            directory.makeDirectory('a/b/c');
            directory.write('a/empty.txt');

            expect(new BundleSizeCheck().measure(directory.path)).toBe(0);
        });

        it('adds up the exact sizes of files at every depth', () => {
            directory.writeBytes('top.bin', 1);
            directory.writeBytes('package/module.py', 20);
            directory.writeBytes('package/nested/deeper/data.bin', 300);
            directory.writeBytes('package/nested/.hidden', 4000);
            directory.writeBytes('other/readme.txt', 50000);

            expect(new BundleSizeCheck().measure(directory.path)).toBe(1 + 20 + 300 + 4000 + 50000);
        });

        it('does not count a symbolic link to a large file outside the directory', () => {
            const largeFile = outside.writeBytes('large.bin', LARGE_FILE_BYTES);
            directory.writeBytes('real.bin', 10);
            directory.linkTo('linked.bin', largeFile);

            expect(new BundleSizeCheck().measure(directory.path)).toBe(10);
        });

        it('does not follow a symbolic link to a directory', () => {
            outside.writeBytes('tree/large.bin', LARGE_FILE_BYTES);
            directory.writeBytes('real.bin', 10);
            directory.linkTo('linkedDirectory', outside.resolve('tree'));

            expect(new BundleSizeCheck().measure(directory.path)).toBe(10);
        });

        it('counts a file once even when a symbolic link inside the directory points at it', () => {
            const realFile = directory.writeBytes('real.bin', 25);
            directory.linkTo('nested/link.bin', realFile);

            expect(new BundleSizeCheck().measure(directory.path)).toBe(25);
        });

        it('does not fail on a symbolic link that points nowhere', () => {
            directory.writeBytes('real.bin', 10);
            directory.linkTo('dangling.bin', outside.resolve('missing.bin'));

            expect(new BundleSizeCheck().measure(directory.path)).toBe(10);
        });

        it('terminates on a symbolic link to its own directory', () => {
            directory.writeBytes('real.bin', 10);
            directory.linkTo('nested/loop', directory.path);

            expect(new BundleSizeCheck().measure(directory.path)).toBe(10);
        });

        it('counts hidden files and files in hidden directories', () => {
            directory.writeBytes('.lock', 3);
            directory.writeBytes('.hidden/.deeper/file.bin', 40);

            expect(new BundleSizeCheck().measure(directory.path)).toBe(43);
        });
    });

    describe('measuring a directory that cannot be read', () => {
        it('names a directory that does not exist', () => {
            const missing = directory.resolve('noSuchDirectory');

            expect(messageThrownBy(() => new BundleSizeCheck().measure(missing))).toContain(missing);
        });

        it('names a path that is a file instead of a directory', () => {
            const file = directory.writeBytes('file.bin', 10);

            expect(messageThrownBy(() => new BundleSizeCheck().measure(file))).toContain(file);
        });

        itWhenPermissionsApply('names an unreadable directory at the top', () => {
            directory.writeBytes('locked/file.bin', 10);
            directory.makeUnreadable('locked');

            try {
                expect(messageThrownBy(() => new BundleSizeCheck().measure(directory.resolve('locked')))).toContain(directory.resolve('locked'));
            } finally {
                directory.makeReadable('locked');
            }
        });

        itWhenPermissionsApply('names an unreadable directory deep in the tree instead of reporting a partial size', () => {
            directory.writeBytes('readable/file.bin', 10);
            directory.writeBytes('package/nested/locked/file.bin', 10);
            directory.makeUnreadable('package/nested/locked');

            try {
                expect(messageThrownBy(() => new BundleSizeCheck().measure(directory.path))).toContain(directory.resolve('package', 'nested', 'locked'));
            } finally {
                directory.makeReadable('package/nested/locked');
            }
        });
    });

    describe('the real limit', () => {
        it('accepts a bundle of exactly 241,172,480 bytes', () => {
            directory.writeSparse('pyarrow/libarrow.so', DEFAULT_LIMIT_BYTES - 1000);
            directory.writeSparse('pydantic/core.so', 1000);

            expect(new BundleSizeCheck().verdict(directory.path)).toEqual({ withinLimit: true, bytes: DEFAULT_LIMIT_BYTES, limitBytes: DEFAULT_LIMIT_BYTES });
        });

        it('rejects a bundle of 241,172,481 bytes', () => {
            directory.writeSparse('pyarrow/libarrow.so', DEFAULT_LIMIT_BYTES - 1000);
            directory.writeSparse('pydantic/core.so', 1001);

            expect(new BundleSizeCheck().verdict(directory.path)).toEqual({ withinLimit: false, bytes: DEFAULT_LIMIT_BYTES + 1, limitBytes: DEFAULT_LIMIT_BYTES });
        });

        it('counts files larger than 4 GiB without overflowing', () => {
            const fourGibibytesAndOneByte = 4 * 1024 * MEBIBYTE + 1;
            directory.writeSparse('huge.bin', fourGibibytesAndOneByte);

            expect(new BundleSizeCheck().verdict(directory.path)).toEqual({ withinLimit: false, bytes: fourGibibytesAndOneByte, limitBytes: DEFAULT_LIMIT_BYTES });
        });
    });

    describe('the verdict', () => {
        let check: BundleSizeCheck;

        beforeEach(() => {
            check = new BundleSizeCheck(SMALL_LIMIT_BYTES);
        });

        it('accepts a directory below the limit', () => {
            directory.writeBytes('file.bin', SMALL_LIMIT_BYTES - 1);

            expect(check.verdict(directory.path)).toEqual({ withinLimit: true, bytes: SMALL_LIMIT_BYTES - 1, limitBytes: SMALL_LIMIT_BYTES });
        });

        it('accepts a directory of exactly the limit', () => {
            directory.writeBytes('first.bin', 60);
            directory.writeBytes('nested/second.bin', 40);

            expect(check.verdict(directory.path)).toEqual({ withinLimit: true, bytes: SMALL_LIMIT_BYTES, limitBytes: SMALL_LIMIT_BYTES });
        });

        it('rejects a directory one byte over the limit', () => {
            directory.writeBytes('first.bin', 60);
            directory.writeBytes('nested/second.bin', 41);

            expect(check.verdict(directory.path)).toEqual({ withinLimit: false, bytes: SMALL_LIMIT_BYTES + 1, limitBytes: SMALL_LIMIT_BYTES });
        });

        it('accepts an empty directory', () => {
            expect(check.verdict(directory.path)).toEqual({ withinLimit: true, bytes: 0, limitBytes: SMALL_LIMIT_BYTES });
        });

        it('accepts a directory whose only large content is behind a symbolic link', () => {
            directory.linkTo('linked.bin', outside.writeBytes('large.bin', LARGE_FILE_BYTES));

            expect(check.verdict(directory.path)).toEqual({ withinLimit: true, bytes: 0, limitBytes: SMALL_LIMIT_BYTES });
        });
    });
});
