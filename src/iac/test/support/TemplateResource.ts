import { JsonObject } from './TemplateJson';

export interface TemplateResource {
    readonly logicalId: string;
    readonly type: string;
    readonly properties: JsonObject;
}
