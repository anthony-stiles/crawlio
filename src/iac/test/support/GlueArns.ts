const GLUE_ARN_PREFIX = 'arn:{{Ref:AWS::Partition}}:glue:{{Ref:AWS::Region}}:{{Ref:AWS::AccountId}}:';

export const GLUE_CATALOG_ARN = `${GLUE_ARN_PREFIX}catalog`;

export function glueDatabaseArn(database: string): string {
    return `${GLUE_ARN_PREFIX}database/${database}`;
}

export function glueTableArn(database: string, table: string): string {
    return `${GLUE_ARN_PREFIX}table/${database}/${table}`;
}
