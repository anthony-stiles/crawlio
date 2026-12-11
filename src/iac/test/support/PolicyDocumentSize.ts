import { asList, asNumber, asText, isJsonObject, JsonObject, JsonValue } from './TemplateJson';

const PSEUDO_PARAMETERS: Readonly<Record<string, string>> = {
    'AWS::Partition': 'aws-us-gov',
    'AWS::Region': 'ap-southeast-4',
    'AWS::AccountId': '123456789012',
    'AWS::URLSuffix': 'amazonaws.com'
};
const RESOURCE_REFERENCE_PLACEHOLDER = 'r'.repeat(64);
const ATTRIBUTE_PLACEHOLDER = 'a'.repeat(128);

export function worstCaseSizeOf(document: JsonValue): number {
    return JSON.stringify(resolveWorstCase(document)).length;
}

export function resolveWorstCase(value: JsonValue): JsonValue {
    if (Array.isArray(value)) {
        return value.map(resolveWorstCase);
    }
    if (!isJsonObject(value)) {
        return value;
    }
    if (isIntrinsic(value)) {
        return resolveIntrinsic(value);
    }

    return Object.fromEntries(Object.entries(value).map(([key, child]) => [key, resolveWorstCase(child)]));
}

function isIntrinsic(value: JsonObject): boolean {
    const keys = Object.keys(value);

    return keys.length === 1 && (keys[0] === 'Ref' || keys[0].startsWith('Fn::'));
}

function resolveIntrinsic(intrinsic: JsonObject): JsonValue {
    if ('Ref' in intrinsic) {
        return resolveReference(asText(intrinsic.Ref));
    }
    if ('Fn::GetAtt' in intrinsic) {
        return ATTRIBUTE_PLACEHOLDER;
    }
    if ('Fn::Join' in intrinsic) {
        const [delimiter, parts] = asList(intrinsic['Fn::Join']);

        return asList(parts)
            .map((part) => String(resolveWorstCase(part)))
            .join(asText(delimiter));
    }
    if ('Fn::Split' in intrinsic) {
        const [delimiter, source] = asList(intrinsic['Fn::Split']);

        return String(resolveWorstCase(source)).split(asText(delimiter));
    }
    if ('Fn::Select' in intrinsic) {
        const [index, options] = asList(intrinsic['Fn::Select']);

        return asList(resolveWorstCase(options)).at(asNumber(index)) ?? RESOURCE_REFERENCE_PLACEHOLDER;
    }

    throw new Error(`Cannot size the unsupported intrinsic ${JSON.stringify(intrinsic)}`);
}

function resolveReference(target: string): string {
    if (!target.startsWith('AWS::')) {
        return RESOURCE_REFERENCE_PLACEHOLDER;
    }
    const resolved = PSEUDO_PARAMETERS[target];
    if (resolved === undefined) {
        throw new Error(`Cannot size the unsupported pseudo parameter ${target}`);
    }

    return resolved;
}
