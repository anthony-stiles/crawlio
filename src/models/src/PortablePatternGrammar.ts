import { PortablePatternScan } from './PortablePatternScan';

export { MAX_CAPTURING_GROUPS, MAX_GROUP_DEPTH, MAX_REPETITION_COUNT } from './PortablePatternLimits';
export { PortablePatternViolation } from './PortablePatternViolation';

export class PortablePatternGrammar {
    check(pattern: string): void {
        new PortablePatternScan(pattern).run();
    }
}
