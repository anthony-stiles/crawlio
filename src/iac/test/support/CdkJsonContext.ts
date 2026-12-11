import { readFileSync } from 'fs';
import { join } from 'path';
import { asObject, JsonObject, JsonValue } from './TemplateJson';

export function cdkJsonContext(): JsonObject {
    const cdkJson = JSON.parse(readFileSync(join(__dirname, '..', '..', 'cdk.json'), 'utf8')) as JsonValue;

    return asObject(asObject(cdkJson).context);
}
