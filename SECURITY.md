# Security policy

## Supported versions

Only the latest `0.1.0a` pre-release receives security fixes.

## Reporting a vulnerability

Do not open a public issue, pull request or discussion for a suspected vulnerability.

Report privately through GitHub private vulnerability reporting: open this repository's **Security** tab and choose **Report a vulnerability**. Include:

- the affected version or commit
- what you found and why it matters
- steps or a minimal config and event that reproduce it
- any suggested fix

You can expect an acknowledgement within five working days. Please allow time to fix the issue before you disclose it publicly.

## Scope

crawlio runs in your AWS account with the IAM roles that its CDK constructs create. Reports about those roles (over-broad grants, resource policies, notification trust) or about how crawlio handles untrusted object keys, object contents and config documents are in scope.

Do not test against buckets, queues or accounts that you do not own.
