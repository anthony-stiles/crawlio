import { join, resolve } from 'path';
import { BundleCheck } from './BundleCheck';

const IAC_ROOT = resolve(__dirname, '..');
const WORKSPACE_ROOT = resolve(IAC_ROOT, '..', '..');
const BUNDLE_DIRECTORY = join(IAC_ROOT, 'cdk.out', 'bundle-check', 'asset');

process.exitCode = new BundleCheck(WORKSPACE_ROOT, BUNDLE_DIRECTORY).run();
