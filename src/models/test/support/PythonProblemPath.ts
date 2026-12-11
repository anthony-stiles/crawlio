const ROOT_POINTER = '/';
const PYTHON_ROOT_PATH = 'document';
const ERROR_SEPARATOR = ': ';
const ARRAY_INDEX = /^(0|[1-9]\d*)$/;
const UNKNOWN_PROPERTY_DETAIL = /^must NOT have additional properties: "(.+)"$/;
const MISSING_PROPERTY_DETAIL = /^must have required property '(.+)'$/;
const NAMED_PROPERTY_DETAILS: readonly RegExp[] = [UNKNOWN_PROPERTY_DETAIL, MISSING_PROPERTY_DETAIL];

export function pointerOfError(error: string): string {
    const separatorIndex = error.indexOf(ERROR_SEPARATOR);
    if (separatorIndex < 0) {
        throw new Error(`Expected "<JSON pointer>: <detail>" but got: ${error}`);
    }

    return error.slice(0, separatorIndex);
}

export function pythonPathOfPointer(pointer: string): string {
    if (pointer === ROOT_POINTER) {
        return PYTHON_ROOT_PATH;
    }

    return pointer.slice(1).split('/').map(decodedSegment).reduce(appendedSegment, '');
}

export function pythonPathOfError(error: string): string {
    const pointer = pointerOfError(error);
    const propertyName = namedPropertyOf(error.slice(pointer.length + ERROR_SEPARATOR.length));

    return pythonPathOfPointer(propertyName === undefined ? pointer : childPointer(pointer, propertyName));
}

function namedPropertyOf(detail: string): string | undefined {
    return NAMED_PROPERTY_DETAILS.map((pattern) => pattern.exec(detail)?.[1]).find((name) => name !== undefined);
}

function childPointer(parentPointer: string, propertyName: string): string {
    return parentPointer === ROOT_POINTER ? `${ROOT_POINTER}${propertyName}` : `${parentPointer}/${propertyName}`;
}

function decodedSegment(segment: string): string {
    return segment.replaceAll('~1', '/').replaceAll('~0', '~');
}

function appendedSegment(path: string, segment: string): string {
    if (ARRAY_INDEX.test(segment)) {
        return `${path}[${segment}]`;
    }

    return path === '' ? segment : `${path}.${segment}`;
}
