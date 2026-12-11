export const GLUE_DENIED_ACTIONS = ['glue:DeleteTable', 'glue:BatchDeleteTable', 'glue:DeleteDatabase'];
export const GLUE_READ_ACTIONS = [
    'glue:GetDatabase',
    'glue:GetTable',
    'glue:GetTables',
    'glue:GetPartitions',
    'glue:BatchGetPartition'
];
export const GLUE_UNCALLED_ACTIONS = ['glue:GetPartition', 'glue:GetPartitionIndexes'];
export const GLUE_WRITE_ACTIONS = [
    'glue:CreateTable',
    'glue:UpdateTable',
    'glue:BatchCreatePartition',
    'glue:BatchDeletePartition',
    'glue:CreatePartitionIndex'
];
export const GLUE_TABLE_VERSION_ACTIONS = ['glue:GetTableVersions', 'glue:BatchDeleteTableVersion', 'glue:DeleteTableVersion'];
export const STATE_READ_ACTIONS = ['dynamodb:GetItem'];
export const STATE_READ_WRITE_ACTIONS = ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:Query'];
export const STATE_RECORD_ACTIONS = ['dynamodb:PutItem'];
export const UNUSED_DYNAMODB_ACTIONS = ['dynamodb:BatchGetItem', 'dynamodb:BatchWriteItem', 'dynamodb:ConditionCheckItem'];
export const INGEST_QUEUE_CONSUME_ACTIONS = [
    'sqs:ReceiveMessage',
    'sqs:ChangeMessageVisibility',
    'sqs:GetQueueUrl',
    'sqs:DeleteMessage',
    'sqs:GetQueueAttributes'
];
export const NEVER_GRANTED_ACTIONS = [...GLUE_TABLE_VERSION_ACTIONS, 'dynamodb:Scan', ...UNUSED_DYNAMODB_ACTIONS];
export const BASIC_EXECUTION_POLICY_ARN = 'arn:{{Ref:AWS::Partition}}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole';
export const RUNTIME_ENVIRONMENT_VARIABLES = [
    'CRAWLIO_ARCHIVE_URI',
    'CRAWLIO_CONFIG_URI',
    'CRAWLIO_DRY_RUN',
    'CRAWLIO_LOG_LEVEL',
    'CRAWLIO_OBJECTS_TABLE',
    'CRAWLIO_STATE_TABLE'
];
export const SOURCE_EVENTS = ['s3:ObjectCreated:*', 's3:ObjectRemoved:*', 's3:LifecycleExpiration:*'];
export const S3_SERVICE_PRINCIPAL = 's3.amazonaws.com';
export const S3_NOTIFICATION_ACTIONS = ['sqs:GetQueueAttributes', 'sqs:GetQueueUrl', 'sqs:SendMessage'];
export const ACCOUNT_ID_REFERENCE = '{{Ref:AWS::AccountId}}';
export const DATA_PROCESSING_S3_ACTIONS = ['s3:GetObject', 's3:GetObjectVersion', 's3:ListBucket', 's3:PutObject'];
export const PLAN_TABLE_S3_ACTIONS = ['s3:GetObject', 's3:ListBucket', 's3:PutObject'];
export const ARCHIVE_PREFIX = 'crawlio/';
export const RECONCILE_PREFIX = 'crawlio/reconcile/';
export const OVERFLOW_POLICY_MARKER = 'OverflowPolicy';
